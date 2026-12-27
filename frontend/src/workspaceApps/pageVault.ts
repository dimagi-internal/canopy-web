/**
 * A TEST COPY's encrypted collections, kept in this page's memory and nowhere else.
 *
 * Practice mode and a draft's test copy show the app's made-up records. Those of an encrypted collection are never
 * sent to canopy-web, and neither is what somebody types or reads from a real file while trying the app: this stands
 * in for the server under the real `sealedCalls`, the real flows of `appVault.ts` and the real screens of
 * `useAppEncryption`, with key pairs made here for the occasion. So the locking screens are tried end to end by someone
 * with no role in the live app, while no real key, passkey, trusted person or record is involved. A reload forgets it.
 *
 * `scenario` is where the locking starts: open already (what a page starts with), or at one of the moments a person
 * meets on the live app. The rules kept here are the server's (`apps/workspace_apps/encrypted_records.py`): only a
 * record sealed under the current key, at the `updated_at` it was read at, by a role the action names.
 */
import { useCallback, useEffect, useRef, useState } from 'react'
import type { AppVault, InstalledApp } from '@/api/workspaceApps'
import { asRows, type AppOp, type Rows } from '@/dynamicViews/protocol'
import { letIn, openAppVault, resealAll, setUpAppVault, type VaultServer } from '@/vault/appVault'
import type { Pins } from '@/vault/trust'
import type { Unlocked } from '@/vault/userKey'
import { generateKeyPair, valueDigest } from '@/vault/zk'
import { MAX_ROWS, isSealedRecord } from './sealedCalls'

export const SCENARIOS = {
  open: 'Unlocked',
  locked: 'Locked, as you left it',
  setup: 'Set up for the first time',
  update: 'A new version to approve',
  admit: 'Someone waiting to be let in',
  left: 'Someone lost access',
  waiting: 'You waiting to be let in',
} as const
export type Scenario = keyof typeof SCENARIOS

type Row = Record<string, unknown>
interface Kept { id: number; collection: string; data: Row; created_at: string; updated_at: string; events: Row[] }
type Model = Record<string, { encrypted?: boolean } | undefined>
interface ActionSpec { op: 'create' | 'update' | 'delete'; collection: string; role: string; bulk?: boolean }

export interface PageVault extends VaultServer {
  me: Unlocked
  scenario: Scenario
  opensItself: boolean
  /** Whether a page's call is on an encrypted collection, so it is answered here and never sent. */
  takes(op: AppOp): boolean
  run(op: AppOp): Promise<unknown>
}

type Place = Pick<Kept, 'id' | 'created_at' | 'updated_at'>
/** Whether a record's id or time is `want`: a value, one of a list, or in a range of times. */
function meets(value: number | string, want: unknown): boolean {
  if (Array.isArray(want)) return !want.length || want.some((w) => meets(value, w))
  if (typeof value === 'number') return value === want
  const at = (v: unknown) => new Date(String(v)).getTime()
  if (typeof want !== 'object' || want === null) return at(value) === at(want)
  return Object.entries(want).every(([op, v]) => {
    const d = at(value) - at(v)
    return op === 'gt' ? d > 0 : op === 'gte' ? d >= 0 : op === 'lt' ? d < 0 : d <= 0
  })
}

/** Records made here are numbered from here, clear of the test copy's own on the server. */
const FIRST_ID = 1_000_000_000
const VAULT_ID = 'vault:test-copy'
const YOU = { id: 'test-you', email: 'you (test key)' }
const COLLEAGUE = { id: 'test-colleague', email: 'made-up colleague' }

interface Setup {
  /** The made-up records of each encrypted collection this person's roles read (the app's `page_records`). */
  records: Record<string, Row[]>
  dataModel: Record<string, unknown>
  roles: readonly string[]
  version: number
}

async function person(who: { id: string; email: string }) {
  const pair = await generateKeyPair()
  return { ...who, unlocked: { userId: who.id, privateKey: pair.privateKey, publicJwk: pair.publicJwk } as Unlocked, jwk: pair.publicJwk }
}
type Person = Awaited<ReturnType<typeof person>>

export async function makePageVault({ records, dataModel, roles, version }: Setup, scenario: Scenario = 'open'): Promise<PageVault> {
  const model = dataModel as Model
  const actions = (dataModel._actions ?? {}) as Record<string, ActionSpec | undefined>
  const [you, colleague] = await Promise.all([person(YOU), person(COLLEAGUE)])
  const people = [you, colleague]

  let clock = 0
  const now = () => new Date(clock = Math.max(Date.now(), clock + 1)).toISOString()  // no two writes at one time
  let ids = FIRST_ID
  const keep = (collection: string, data: Row, action = 'made-up record'): Kept => {
    const at = now()
    const row: Kept = { id: ids++, collection, data, created_at: at, updated_at: at, events: [event(action, 'create', at)] }
    rows.push(row)
    return row
  }
  const event = (action: string, op: string, at: string): Row => ({ action, op, changes: {}, effects: [], actor: YOU.email, at })
  const rows: Kept[] = []
  for (const [collection, list] of Object.entries(records)) for (const r of list) keep(collection, structuredClone(r))

  // --- the key: what canopy-web would store of it
  let kv = 0
  let wraps: { target: string; wrap: unknown }[] = []
  let values: Record<string, string> = {}
  let withRole = [you]                       // who has a role that reads the data
  let rotate = false
  const pins: Pins = {}
  const dataKey = () => Math.max(0, ...Object.keys(values).map((n) => Number(/^~data-key-(\d+)$/.exec(n)?.[1] ?? 0)))
  const clear = () => rows.filter((r) => !isSealedRecord(r.data))
  const stale = () => rows.filter((r) => isSealedRecord(r.data) && r.data._dk !== dataKey())
  const publicly = (p: Person) => ({ kind: 'member', target: p.id, public_jwk: p.jwk, email: p.email, label: p.email })
  const state = (): AppVault => ({
    zk: {
      agent_id: VAULT_ID, kv, values: { ...values }, rotation_recommended: rotate,
      wraps: wraps.map((w) => ({ ...publicly(people.find((p) => p.id === w.target)!), ...w, kv, current: withRole.some((p) => p.id === w.target) })),
      pending: kv === 0 ? [] : withRole.filter((p) => !wraps.some((w) => w.target === p.id)).map(publicly),
    },
    data_key: dataKey(), clear: clear().length, stale: stale().length,
    version: { number: version, note: scenario === 'update' ? 'This is where the release note goes.' : '',
               published_by: `The ${COLLEAGUE.email}`, published_at: new Date().toISOString(), reach_changes: [] },
  }) as unknown as AppVault
  const need = (ok: boolean, why: string) => { if (!ok) throw new Error(why) }
  const took = (list: readonly { target?: string | null; wrap: unknown }[]) => list.map((w) => ({ target: w.target ?? '', wrap: w.wrap }))
  const readable = (collection: string) => collection in records  // the server sends those alone

  const serverFor = (p: Person): VaultServer => ({
    load: async () => state(),
    keyset: async () => ({ exists: true, user_id: p.id, public_jwk: p.jwk, prf_input: '', test_key: true, rsa_kid: '',
                           seals: [{ alg: 'recovery' }] }) as unknown as Awaited<ReturnType<VaultServer['keyset']>>,
    async enable(body) {
      need(kv === 0, 'this app’s encryption is already set up')
      kv = 1
      wraps = took(body.wraps)
      values = Object.fromEntries((body.values ?? []).map((v) => [v.name, v.value_zk]))
      return state()
    },
    async addWraps(body) {
      need(body.kv === kv, 'the key was changed meanwhile: reload')
      wraps = [...wraps.filter((w) => !body.wraps.some((n) => n.target === w.target)), ...took(body.wraps)]
      return state()
    },
    async rotate(body) {
      need(body.new_kv === kv + 1, 'the key was changed meanwhile: reload')
      kv = body.new_kv
      wraps = took(body.wraps)
      values = Object.fromEntries((body.values ?? []).map((v) => [v.name, v.value_zk]))
      rotate = false
      return state()
    },
    async approve(body) {
      for (const v of body.values) {
        need(v.expect === await valueDigest(values[v.name] ?? ''), 'someone approved a version meanwhile: reload')
        values = { ...values, [v.name]: v.value_zk }
      }
      return state()
    },
    toReseal: async (after) => [...clear(), ...stale()].filter((r) => r.id > after).sort((a, b) => a.id - b.id).slice(0, 200)
      .map((r) => ({ id: r.id, collection: r.collection, updated_at: r.updated_at, data: structuredClone(r.data) })),
    async reseal(body) {
      let done = 0
      for (const { id, input } of body.records) {
        const row = rows.find((r) => r.id === id)
        const { _updated_at, ...sealed } = input as Row
        if (!row || row.updated_at !== _updated_at) continue
        row.data = sealed
        done++
      }
      return { done, clear: clear().length, stale: stale().length } as unknown as Awaited<ReturnType<VaultServer['reseal']>>
    },
    pins: () => pins,
    pin: (userId, thumb, email) => { pins[userId] = { jkt: thumb, email, pinned_at: new Date().toISOString() } },
  })

  // --- the records: what sealedCalls asks of the server
  const shown = (r: Kept): Row => ({ ...structuredClone(r.data), id: r.id, created_at: r.created_at, updated_at: r.updated_at })
  function write(name: string, spec: ActionSpec, record: number | null | undefined, input: Row): Row {
    need(roles.includes(spec.role), `'${name}' needs the '${spec.role}' role`)
    const row = spec.op === 'create' ? null : rows.find((r) => r.id === record && r.collection === spec.collection)
    need(row !== undefined, `no ${spec.collection} ${record ?? ''}`.trim())
    if (spec.op === 'delete') {
      rows.splice(rows.indexOf(row!), 1)
      return { id: row!.id, _effects: [] }
    }
    const { _updated_at, ...sealed } = input
    need(isSealedRecord(sealed) && sealed._dk === dataKey(), 'this collection is encrypted: only a record sealed under the current key is taken')
    if (!row) return shown(keep(spec.collection, sealed, name))
    need(row.updated_at === _updated_at, 'someone else changed this record since you read it: read it again')
    row.data = sealed
    row.updated_at = now()
    row.events.unshift(event(name, 'update', row.updated_at))
    return shown(row)
  }

  /** What the server answers of an encrypted collection (`paging.py`): matched on the id and its own times only. */
  function page(of: Kept[], op: Extract<AppOp, { op: 'query' }>): Rows {
    const order = op.order ?? '-created_at'
    const by = order.replace(/^-/, '') as 'created_at' | 'updated_at'
    const sign = order.startsWith('-') ? -1 : 1
    const place = (a: Place, b: Place) => sign * a[by].localeCompare(b[by]) || b.id - a.id
    const found = of.filter((r) => Object.entries(op.where ?? {}).every(([f, want]) => meets(r[f as keyof Place], want))).sort(place)
    const rest = op.after ? found.filter((r) => place(r, JSON.parse(op.after!) as Place) > 0) : found
    const out = rest.slice(0, op.limit ?? MAX_ROWS)
    const more = rest.length > out.length
    const { id, created_at, updated_at } = out[out.length - 1] ?? {}
    return asRows(out.map(shown), { more, next: more ? JSON.stringify({ id, created_at, updated_at }) : null,
                                    count: op.count ? found.length : undefined })
  }

  // --- where the locking starts
  const first = scenario === 'waiting' ? colleague : you
  const yes = async () => true
  if (scenario === 'waiting') withRole = [colleague, you]
  if (scenario !== 'setup') {
    const s = serverFor(first)
    await setUpAppVault(s, { ...state(), version: { ...state().version, number: scenario === 'update' ? version - 1 : version } }, first.unlocked)
    await resealAll(s, await openAppVault(state(), first.unlocked))
  }
  if (scenario === 'admit' || scenario === 'left') withRole = [you, colleague]
  if (scenario === 'left') {
    await letIn(serverFor(you), state(), state().zk.pending[0], you.unlocked, yes)
    withRole = [you]
    rotate = true
  }

  const mine = serverFor(you)
  let looks = 0
  return {
    ...mine,
    // Waiting: the made-up colleague lets you in while you wait, so the second look finds the door open.
    async load() {
      if (scenario === 'waiting' && ++looks === 2) await letIn(serverFor(colleague), state(), state().zk.pending[0], colleague.unlocked, yes)
      return state()
    },
    me: you.unlocked,
    scenario,
    opensItself: scenario === 'open',
    takes(op) {
      if (op.op === 'query') return !!model[op.collection]?.encrypted
      if (op.op === 'act' || op.op === 'bulk' || op.op === 'create_many') return !!model[actions[op.action]?.collection ?? '']?.encrypted
      return op.op === 'history' && op.record >= FIRST_ID
    },
    async run(op) {
      if (op.op === 'query') {
        need(readable(op.collection), `your roles do not read '${op.collection}'`)
        return page(rows.filter((r) => r.collection === op.collection), op)
      }
      if (op.op === 'act') return write(op.action, actions[op.action]!, op.record, op.input ?? {})
      if (op.op === 'create_many') {  // all or none, as the server does it
        const before = rows.length
        try {
          return op.inputs.map((input) => write(op.action, actions[op.action]!, null, input))
        } catch (e) {
          rows.length = before
          throw e
        }
      }
      if (op.op === 'bulk') {  // only a bulk delete gets here: `sealedCalls` seals the others one by one
        const done: number[] = []
        const failed: { id: number; error: string }[] = []
        for (const id of new Set(op.records)) {
          try {
            write(op.action, actions[op.action]!, id, {})
            done.push(id)
          } catch (e) {
            failed.push({ id, error: e instanceof Error ? e.message : String(e) })
          }
        }
        return { done, failed }
      }
      const row = op.op === 'history' ? rows.find((r) => r.id === op.record && readable(r.collection)) : undefined
      need(!!row, 'record not found')
      return structuredClone(row!.events)
    },
  }
}
/** Kept while this tab is open, so what someone tried survives moving between the app's pages. */
const copies = new Map<string, Promise<PageVault>>()

export const forgetPageVault = (copy: string): void => { copies.delete(copy) }

/** The page's own vault for test copy `copy` (null: not a test copy) when the viewer reads an encrypted collection of
 *  it; `making` until its keys exist. `start` begins it again at another moment of the locking. */
export function usePageVault(copy: string | null, app: InstalledApp | null):
    { vault: PageVault | null; making: boolean; start: (scenario: Scenario) => void } {
  const [vault, setVault] = useState<PageVault | null>(null)
  const [round, setRound] = useState(0)
  const on = !!copy && Object.keys(app?.page_records ?? {}).length > 0

  // Through a ref: opening another page brings a new `app` for the same copy, which must not start its vault again.
  const latest = useRef(app)
  latest.current = app
  const make = useCallback((scenario: Scenario) => {
    const a = latest.current!
    return makePageVault({
      records: a.page_records as Record<string, Row[]>, dataModel: a.data_model as Record<string, unknown>,
      roles: [...a.my_roles], version: a.live_version,
    }, scenario)
  }, [])

  useEffect(() => {
    let stopped = false
    setVault(null)
    if (!on || !copy) return
    if (!copies.has(copy)) copies.set(copy, make('open'))
    void copies.get(copy)!.then((v) => { if (!stopped) setVault(v) })
    return () => { stopped = true }
  }, [on, copy, make, round])

  const start = useCallback((scenario: Scenario) => {
    if (!copy) return
    copies.set(copy, make(scenario))
    setRound((n) => n + 1)
  }, [copy, make])
  return { vault: on ? vault : null, making: on && !vault, start }
}
