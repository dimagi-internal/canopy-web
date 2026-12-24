/**
 * An app's calls on its ENCRYPTED collections (`"encrypted": true` in the manifest), answered in the
 * canopy page around the sandbox: records are sealed here before they are sent and opened here after
 * they are read, so canopy-web stores ciphertext and the app's own code calls `app.query` / `app.act`
 * as for any collection. The frame never receives a key. What the server does for a clear collection
 * (match, order, defaults, required fields, limits) is done here, since it cannot read a field.
 * Design: docs/architecture/app-encryption.md.
 */
import type { AppOp } from '@/dynamicViews/protocol'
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

function matches(row: Row, where: Row): boolean {
  return Object.entries(where).every(([k, v]) => (Array.isArray(v) ? v.includes(row[k]) : row[k] === v))
}

function compare(a: unknown, b: unknown): number {
  if (isEmpty(a) || isEmpty(b)) return isEmpty(a) && isEmpty(b) ? 0 : isEmpty(a) ? 1 : -1  // empty last, ascending
  if (typeof a === 'number' && typeof b === 'number') return a - b
  return String(a) < String(b) ? -1 : String(a) > String(b) ? 1 : 0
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

  async function query(op: Extract<AppOp, { op: 'query' }>, coll: Collection): Promise<Row[]> {
    const k = open()
    const { id, ...where } = op.where ?? {}
    const order = op.order ?? '-created_at'
    const by = order.replace(/^-/, '')
    for (const f of [...Object.keys(where), ...(OWN_TIMES.includes(by) ? [] : [by])]) {
      if (!coll.fields[f]) throw new Error(`'${f}' is not a field of '${op.collection}'`)
      if (coll.fields[f].type === 'json') throw new Error(`'${f}' is a json field: it can't be matched or ordered on`)
    }
    const limit = Math.max(1, Math.min(Number(op.limit ?? 100) || 100, MAX_ROWS))
    const here = Object.keys(where).length > 0 || !OWN_TIMES.includes(by)  // decided on what only this page can read
    const rows = await raw({ op: 'query', collection: op.collection, ...(id === undefined ? {} : { where: { id } }),
                             order: OWN_TIMES.includes(by) ? order : '-created_at', limit: here ? MAX_ROWS : limit }) as Row[]
    if (here && rows.length === MAX_ROWS) {
      throw new Error(`'${op.collection}' holds more than ${MAX_ROWS} records, too many to search in the browser. `
        + 'Read them by created_at, or keep fewer, larger records.')
    }
    const opened = (await Promise.all(rows.map((r) => openRow(k, op.collection, r)))).filter((r) => matches(r, where))
    if (!OWN_TIMES.includes(by)) {
      const sign = order.startsWith('-') ? -1 : 1
      opened.sort((a, b) => sign * compare(a[by], b[by]))
    }
    return opened.slice(0, limit)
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

  return async (op) => {
    if (op.op === 'query') {
      const coll = encrypted(op.collection)
      return coll ? query(op, coll) : raw(op)
    }
    if (op.op !== 'act' && op.op !== 'bulk') return raw(op)
    const spec = Object.prototype.hasOwnProperty.call(actions, op.action) ? actions[op.action] : undefined
    const coll = encrypted(spec?.collection)
    if (!spec || !coll) return raw(op)
    if (op.op === 'act') return act(op, spec, coll)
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
