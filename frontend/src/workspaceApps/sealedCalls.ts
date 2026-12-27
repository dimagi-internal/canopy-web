/**
 * An app's calls on its ENCRYPTED collections (`"encrypted": true` in the manifest), answered in the
 * canopy page around the sandbox: records are sealed here before they are sent and opened here after
 * they are read, so canopy-web stores ciphertext and the app's own code calls `app.query` / `app.act`
 * as for any collection. The frame never receives a key. What the server does for a clear collection
 * (match, order, defaults, required fields, limits) is done here, since it cannot read a field.
 * Design: docs/architecture/app-encryption.md.
 */
import { asRows, type AppOp, type Rows } from '@/dynamicViews/protocol'
import { b64u, decryptValue, encryptValue, randomBytes } from '@/vault/zk'

/** The app's opened key, held in this page's memory only. */
export interface AppKey {
  /** What a sealed value is bound to: the app's vault (`vault:<id>`). */
  bindingId: string
  /** Data keys by number; records are sealed under `current`. */
  dataKeys: ReadonlyMap<number, Uint8Array>
  current: number
}

export interface SealedRecord { _sealed: string; _uid: string; _dk: number }
type Row = Record<string, unknown>
interface Field {
  type: string; label?: string; required?: boolean; options?: string[]; hidden_options?: string[]
  default?: unknown; max?: number; min?: number; max_kb?: number
}
interface Collection { encrypted?: boolean; fields: Record<string, Field> }
interface Action { op: 'create' | 'update' | 'delete'; collection: string; input: string[] }

/** The most records one read returns (`services.MAX_QUERY_LIMIT`). */
export const MAX_ROWS = 2000
/** The most records a match or an order on a field looks through: each is fetched and opened in this browser. */
export const MAX_SEARCH = 20_000
/** The most values one filter list names (`paging.MAX_LIST`). */
export const MAX_LIST = 200
const OWN_TIMES = ['created_at', 'updated_at']

export const LOCKED = 'This app’s data is encrypted. Open the app on canopy and unlock it there.'

const nameOf = (collection: string, uid: string) => `~record/${collection}/${uid}`

export const isSealedRecord = (data: Row): data is Row & SealedRecord => typeof data._sealed === 'string'

/** A record's fields, sealed under the current data key and bound to its collection and its own id. */
export async function sealRecord(key: AppKey, collection: string, data: Row, uid?: string): Promise<SealedRecord> {
  const id = uid ?? b64u(randomBytes(16))
  const dk = key.dataKeys.get(key.current)
  if (!dk) throw new Error(LOCKED)
  return { _sealed: await encryptValue(dk, key.bindingId, nameOf(collection, id), key.current, JSON.stringify(data)),
           _uid: id, _dk: key.current }
}

/** What a sealed record says. Throws when it was changed, moved from another record, or needs a key not held. */
export async function openRecord(key: AppKey, collection: string, rec: SealedRecord): Promise<Row> {
  const dk = key.dataKeys.get(rec._dk)
  if (!dk) throw new Error('This record is locked with a key this page does not hold. Reload the page and unlock it again.')
  return JSON.parse(await decryptValue(dk, key.bindingId, nameOf(collection, rec._uid), rec._dk, rec._sealed)) as Row
}

/** A stored row as the app sees it: its fields, `id`, `created_at`, `updated_at`. A row saved before its
 *  collection was encrypted is already that. */
async function openRow(key: AppKey, collection: string, row: Row): Promise<Row> {
  if (!isSealedRecord(row)) return row
  const { id, created_at, updated_at } = row
  return { ...await openRecord(key, collection, row), id, created_at, updated_at }
}

const isEmpty = (v: unknown) => v === null || v === undefined || v === ''

/** One field's value as the server would take it (`services._coerce`), or an error a person can read. */
function coerce(name: string, f: Field, value: unknown): unknown {
  if (isEmpty(value)) return null
  const bad = (why: string) => { throw new Error(`${f.label ?? name} ${why}`) }
  switch (f.type) {
    case 'text':
    case 'longtext': {
      if (typeof value !== 'string') return bad('must be text')
      const v = f.type === 'text' ? value.trim() : value
      if (f.max !== undefined && v.length > f.max) bad(`is longer than ${f.max} characters`)
      return v
    }
    case 'email': {
      const v = String(value).trim().toLowerCase()
      if (v.length > 254 || !/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(v)) bad('must be an email address')
      return v
    }
    case 'url': {
      const v = String(value).trim()
      if (v.length > 2000 || !/^https?:\/\//.test(v)) bad('must be an http(s) link')
      return v
    }
    case 'number': {
      const v = typeof value === 'number' ? value : typeof value === 'string' ? Number(value) : NaN
      if (!Number.isFinite(v)) bad('must be a number')
      if ((f.min !== undefined && v < f.min) || (f.max !== undefined && v > f.max)) bad('is out of range')
      return v
    }
    case 'bool':
      return typeof value === 'boolean' ? value : bad('must be true or false')
    case 'enum': {
      const shown = (f.options ?? []).filter((o) => !(f.hidden_options ?? []).includes(o))
      return shown.includes(value as string) ? value : bad(`must be one of: ${shown.join(', ')}`)
    }
    case 'date': {
      const v = String(value)
      const d = /^\d{4}-\d{2}-\d{2}$/.test(v) ? new Date(`${v}T00:00:00Z`) : null
      if (!d || Number.isNaN(d.getTime()) || d.toISOString().slice(0, 10) !== v) bad('must be a real date (YYYY-MM-DD)')
      return v
    }
    case 'json': {
      const text = JSON.stringify(value)
      if (text === undefined) bad('must be plain JSON')
      if (f.max_kb !== undefined && new TextEncoder().encode(text).length > f.max_kb * 1024) bad(`is larger than ${f.max_kb} KB`)
      return value
    }
    default:
      return bad('cannot be kept in an encrypted collection')
  }
}

/** The record after a write: `before` with `input` applied, defaults on a create, required fields present. */
export function applyInput(coll: Collection, action: string, spec: Action, input: Row, before: Row | null): Row {
  const unknown = Object.keys(input).filter((k) => !spec.input.includes(k)).sort()
  if (unknown.length) throw new Error(`'${action}' does not take: ${unknown.join(', ')}`)
  const out: Row = { ...(before ?? {}) }
  for (const [k, v] of Object.entries(input)) out[k] = coerce(k, coll.fields[k], v)
  if (!before) {
    for (const [k, f] of Object.entries(coll.fields)) if (isEmpty(out[k]) && f.default !== undefined) out[k] = f.default
  }
  const missing = Object.entries(coll.fields).filter(([k, f]) => f.required && isEmpty(out[k])).map(([k, f]) => f.label ?? k)
  if (missing.length) throw new Error(`required: ${missing.join(', ')}`)
  return Object.fromEntries(Object.entries(out).filter(([, v]) => v !== null && v !== undefined))
}

const RANGE: Record<string, (order: number) => boolean> = { gt: (o) => o > 0, gte: (o) => o >= 0, lt: (o) => o < 0, lte: (o) => o <= 0 }
const isRange = (v: unknown): v is Row => typeof v === 'object' && v !== null && !Array.isArray(v)

/** What the server refuses of a clear collection's filter (`paging.py`), refused here in the same words. */
function checkFilter(name: string, f: Field, v: unknown): void {
  if (Array.isArray(v) && v.length > MAX_LIST) {
    throw new Error(`'${name}' lists ${v.length} values and a filter takes at most ${MAX_LIST}: split the read, or match on something else`)
  }
  if (!isRange(v)) return
  if (f.type !== 'number' && f.type !== 'date') throw new Error(`'${name}' is not a number or a date: it can't be matched on a range`)
  const ops = Object.keys(v)
  if (!ops.length || ops.some((op) => !(op in RANGE))) throw new Error(`a range on '${name}' takes ${Object.keys(RANGE).join(', ')}`)
  for (const op of ops) {
    if (f.type === 'number' ? typeof v[op] !== 'number' : typeof v[op] !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(v[op])) {
      throw new Error(`${name}.${op} must be a ${f.type === 'number' ? 'number' : 'date (YYYY-MM-DD)'}`)
    }
  }
}

function matches(row: Row, where: Row): boolean {
  return Object.entries(where).every(([k, v]) => {
    if (Array.isArray(v)) return v.includes(row[k])
    if (isRange(v)) return !isEmpty(row[k]) && Object.entries(v).every(([op, bound]) => RANGE[op](compare(row[k], bound)))
    return row[k] === v
  })
}

function compare(a: unknown, b: unknown): number {
  if (isEmpty(a) || isEmpty(b)) return isEmpty(a) && isEmpty(b) ? 0 : isEmpty(a) ? 1 : -1  // empty last, ascending
  if (typeof a === 'number' && typeof b === 'number') return a - b
  return String(a) < String(b) ? -1 : String(a) > String(b) ? 1 : 0
}

/** The place a page ended, for `after`. It holds a field's value, so it stays here: never sent to the server. */
const packPlace = (order: string, value: unknown, id: unknown) => JSON.stringify([order, value ?? null, id])

function unpackPlace(after: string, order: string): { value: unknown; id: unknown } {
  let place: unknown
  try { place = JSON.parse(after) } catch { place = null }
  if (!Array.isArray(place) || place.length !== 3) throw new Error('after must be the `next` of the page before, unchanged')
  if (place[0] !== order) throw new Error(`after is from a read ordered by '${place[0]}': keep the same order, or start again without it`)
  return { value: place[1], id: place[2] }
}

type Call = (op: AppOp) => Promise<unknown>

/**
 * `raw` (the app's calls to canopy-web) with encrypted collections sealed and opened here. `key()` is the
 * app's opened key, or null where it is not open (locked, or a page on another site or in the extension):
 * a call on an encrypted collection is then refused, and every other call goes through.
 */
export function sealedCalls(raw: Call, dataModel: Record<string, unknown>, key: () => AppKey | null): Call {
  const model = dataModel as Record<string, Collection | undefined>
  const actions = (dataModel._actions ?? {}) as Record<string, Action | undefined>
  const encrypted = (c: string | undefined) => (c && !c.startsWith('_') && model[c]?.encrypted ? model[c] : undefined)
  if (!Object.keys(model).some(encrypted)) return raw

  const open = () => {
    const k = key()
    if (!k) throw new Error(LOCKED)
    return k
  }

  /** Every row of a collection the server's own filters leave, opened: what a match on a field looks through. */
  async function readAll(k: AppKey, collection: string, where: Row, order: string): Promise<Row[]> {
    const out: Row[] = []
    let after: string | undefined
    do {
      const rows = await raw({ op: 'query', collection, where, order, limit: MAX_ROWS, ...(after ? { after } : {}) }) as Rows
      out.push(...await Promise.all(rows.map((r) => openRow(k, collection, r))))
      after = rows.more ? rows.next ?? undefined : undefined
      if (after && out.length >= MAX_SEARCH) {
        throw new Error(`'${collection}' holds more than ${MAX_SEARCH} records, too many to search in the browser. `
          + 'Match on created_at first, read it page by page, or keep fewer, larger records.')
      }
    } while (after)
    return out
  }

  async function query(op: Extract<AppOp, { op: 'query' }>, coll: Collection): Promise<Rows> {
    const k = open()
    const theirs: Row = {}  // what the server can match: the id and its own times
    const where: Row = {}
    for (const [f, v] of Object.entries(op.where ?? {})) (f === 'id' || OWN_TIMES.includes(f) ? theirs : where)[f] = v
    const order = op.order ?? '-created_at'
    const by = order.replace(/^-/, '')
    for (const f of [...Object.keys(where), ...(OWN_TIMES.includes(by) ? [] : [by])]) {
      if (!coll.fields[f]) throw new Error(`'${f}' is not a field of '${op.collection}'`)
      if (coll.fields[f].type === 'json') throw new Error(`'${f}' is a json field: it can't be matched or ordered on`)
    }
    for (const [f, v] of Object.entries(where)) checkFilter(f, coll.fields[f], v)
    const limit = Math.max(1, Math.min(Number(op.limit ?? 100) || 100, MAX_ROWS))
    if (!Object.keys(where).length && OWN_TIMES.includes(by)) {
      const rows = await raw({ op: 'query', collection: op.collection, ...(Object.keys(theirs).length ? { where: theirs } : {}), order, limit,
                               ...(op.after ? { after: op.after } : {}), ...(op.count ? { count: true } : {}) }) as Rows
      return asRows(await Promise.all(rows.map((r) => openRow(k, op.collection, r))),
                    { more: !!rows.more, next: rows.next, count: rows.count })
    }
    // Decided on what only this page can read: open them all, then match, order and cut here.
    const sign = order.startsWith('-') ? -1 : 1
    const place = (a: Row, b: Row) => sign * compare(a[by], b[by]) || Number(b.id) - Number(a.id)
    let found = (await readAll(k, op.collection, theirs, OWN_TIMES.includes(by) ? order : '-created_at'))
      .filter((r) => matches(r, where)).sort(place)
    const count = found.length
    if (op.after) {
      const last = unpackPlace(op.after, order)
      found = found.filter((r) => place(r, { [by]: last.value, id: last.id }) > 0)
    }
    const rows = found.slice(0, limit)
    const more = found.length > limit
    const end = rows[rows.length - 1]
    return asRows(rows, { more, next: more ? packPlace(order, end[by], end.id) : null, count: op.count ? count : undefined })
  }

  async function act(op: Extract<AppOp, { op: 'act' }>, spec: Action, coll: Collection): Promise<unknown> {
    if (spec.op === 'delete') return raw(op)
    const k = open()
    let before: Row | null = null
    let uid: string | undefined
    let readAt: string | undefined
    if (spec.op === 'update') {
      const [row] = await raw({ op: 'query', collection: spec.collection, where: { id: op.record ?? 0 }, limit: 1 }) as Row[]
      if (!row) throw new Error(`no ${spec.collection} ${op.record ?? ''}`.trim())
      const { id: _id, created_at: _c, updated_at, ...fields } = await openRow(k, spec.collection, row)
      before = fields
      uid = isSealedRecord(row) ? row._uid : undefined
      readAt = updated_at as string
    }
    const data = applyInput(coll, op.action, spec, op.input ?? {}, before)
    const sealed = await sealRecord(k, spec.collection, data, uid)
    const saved = await raw({ ...op, input: { ...sealed, ...(readAt ? { _updated_at: readAt } : {}) } }) as Row
    return { ...data, id: saved.id, created_at: saved.created_at, updated_at: saved.updated_at, _effects: [] }
  }

  async function createMany(op: Extract<AppOp, { op: 'create_many' }>, spec: Action, coll: Collection): Promise<Row[]> {
    if (spec.op !== 'create') return raw(op) as Promise<Row[]>  // refused there, in its own words
    const k = open()
    const rows = op.inputs.map((input, i) => {
      try {
        return applyInput(coll, op.action, spec, input ?? {}, null)
      } catch (e) {
        throw new Error(`row ${i + 1}: ${e instanceof Error ? e.message : String(e)}. Nothing was saved`)
      }
    })
    const inputs = await Promise.all(rows.map((data) => sealRecord(k, spec.collection, data))) as unknown as Row[]
    const saved = await raw({ ...op, inputs }) as Row[]
    return saved.map((r, i) => ({ ...rows[i], id: r.id, created_at: r.created_at, updated_at: r.updated_at, _effects: [] }))
  }

  return async (op) => {
    if (op.op === 'query') {
      const coll = encrypted(op.collection)
      return coll ? query(op, coll) : raw(op)
    }
    if (op.op !== 'act' && op.op !== 'bulk' && op.op !== 'create_many') return raw(op)
    const spec = Object.prototype.hasOwnProperty.call(actions, op.action) ? actions[op.action] : undefined
    const coll = encrypted(spec?.collection)
    if (!spec || !coll) return raw(op)
    if (op.op === 'act') return act(op, spec, coll)
    if (op.op === 'create_many') return createMany(op, spec, coll)
    if (spec.op === 'delete') return raw(op)
    // Each record is its own sealed write, one at a time; one refused does not undo the others.
    const done: number[] = []
    const failed: { id: number; error: string }[] = []
    for (const id of [...new Set(op.records)]) {
      try {
        await act({ op: 'act', action: op.action, record: id, input: op.input, params: op.params }, spec, coll)
        done.push(id)
      } catch (e) {
        failed.push({ id, error: e instanceof Error ? e.message : String(e) })
      }
    }
    return { done, failed }
  }
}
